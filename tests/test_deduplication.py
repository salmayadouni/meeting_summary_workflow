"""Text normalisation, similarity and meeting fingerprints (duplicate-email detection)."""

import unittest

from src.services.deduplication import meeting_fingerprint, normalize_text, similarity


class NormalizeTextTests(unittest.TestCase):
    def test_lowercases_and_collapses_whitespace(self):
        self.assertEqual(normalize_text("  Sprint   Review\n\tQ3 "), "sprint review q3")

    def test_replaces_em_dash_with_hyphen(self):
        self.assertEqual(normalize_text("Sync — May"), "sync - may")

    def test_empty_string(self):
        self.assertEqual(normalize_text(""), "")


class SimilarityTests(unittest.TestCase):
    def test_identical_strings_ignoring_case_and_padding(self):
        self.assertEqual(similarity("  Team Sync ", "team sync"), 1.0)

    def test_completely_different_strings(self):
        self.assertLess(similarity("budget review", "xyz"), 0.3)

    def test_is_symmetric_for_close_strings(self):
        self.assertAlmostEqual(similarity("team sync", "team synch"), similarity("team synch", "team sync"))


class MeetingFingerprintTests(unittest.TestCase):
    def test_combines_all_fields_in_order(self):
        data = {
            "meeting_title": "Sprint Review",
            "attendees": ["Alice", "Bob"],
            "absentees": ["Carol"],
            "key_decisions": ["Ship v2"],
            "action_items": ["Alice writes docs"],
            "next_meeting": "Team Sync",
        }
        self.assertEqual(
            meeting_fingerprint(data),
            "sprint review alice bob carol ship v2 alice writes docs team sync",
        )

    def test_missing_fields_reduce_to_title(self):
        self.assertEqual(meeting_fingerprint({"meeting_title": "  Team   Sync "}), "team sync")

    def test_empty_data(self):
        self.assertEqual(meeting_fingerprint({}), "")

    def test_same_meeting_gives_same_fingerprint(self):
        a = {"meeting_title": "Sync", "attendees": ["Alice"]}
        b = {"meeting_title": "SYNC", "attendees": ["alice"]}
        self.assertEqual(meeting_fingerprint(a), meeting_fingerprint(b))


if __name__ == "__main__":
    unittest.main()
