"""Calendar-invite (.ics) generation attached to agent emails."""

import unittest

from src.agent.meeting_agent import _generate_ics as generate_ics


class GenerateIcsTests(unittest.TestCase):
    def test_iso_date_and_time(self):
        ics = generate_ics("Team Sync", "2026-05-11", "10:00", "Zoom")
        self.assertTrue(ics.startswith("BEGIN:VCALENDAR"))
        self.assertIn("DTSTART:20260511T100000", ics)
        self.assertIn("DTEND:20260511T110000", ics)  # one-hour event
        self.assertIn("SUMMARY:Team Sync", ics)
        self.assertIn("LOCATION:Zoom", ics)
        self.assertTrue(ics.endswith("END:VCALENDAR"))

    def test_written_date_with_ordinal_suffix(self):
        ics = generate_ics("Demo", "May 21st, 2026", "14:30", "Room A")
        self.assertIn("DTSTART:20260521T143000", ics)

    def test_date_without_valid_time_falls_back_to_midnight(self):
        ics = generate_ics("Demo", "2026-05-21", "not-a-time", "TBD")
        self.assertIn("DTSTART:20260521T000000", ics)

    def test_unparseable_date_returns_empty_string(self):
        self.assertEqual(generate_ics("Demo", "next Tuesday", "10:00", "TBD"), "")


if __name__ == "__main__":
    unittest.main()
