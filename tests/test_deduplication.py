"""Text normalisation, similarity and meeting fingerprints (duplicate-email detection)."""

import unittest

from src.services.deduplication import (
    find_most_similar_email,
    fingerprint_similarity,
    meeting_fingerprint,
    normalize_date,
    normalize_text,
    similarity,
)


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


class NormalizeDateTests(unittest.TestCase):
    def test_written_formats_become_iso(self):
        for value in ["2026-05-04", "May 4, 2026", "May 4th 2026", "May 4 2026", " 2026-05-04 "]:
            with self.subTest(value=value):
                self.assertEqual(normalize_date(value), "2026-05-04")

    def test_unparseable_or_missing_date(self):
        self.assertEqual(normalize_date("Next  Tuesday"), "next tuesday")
        self.assertEqual(normalize_date(""), "")
        self.assertEqual(normalize_date(None), "")


class MeetingFingerprintTests(unittest.TestCase):
    def test_fingerprint_is_normalised_date_and_title(self):
        self.assertEqual(meeting_fingerprint("  Sprint   Review — Q3 ", "May 4, 2026"), ("2026-05-04", "sprint review - q3"))

    def test_same_meeting_written_differently_gives_same_fingerprint(self):
        self.assertEqual(meeting_fingerprint("SPRINT review", "2026-05-04"),
                         meeting_fingerprint("Sprint Review", "May 4th 2026"))

    def test_different_known_dates_never_match(self):
        self.assertEqual(fingerprint_similarity(("2026-05-04", "sync"), ("2026-05-11", "sync")), 0.0)

    def test_unknown_date_falls_back_to_title(self):
        self.assertEqual(fingerprint_similarity(("", "sync"), ("2026-05-11", "sync")), 1.0)

    def test_find_most_similar_email_filters_by_person(self):
        emails = [
            {"name": "Bob", "meeting_title": "Sync", "meeting_date": "2026-05-04"},
            {"name": "Alice", "meeting_title": "Retro", "meeting_date": "2026-05-04"},
            {"name": "alice", "meeting_title": "Sync", "meeting_date": "2026-05-04"},
        ]
        score, match = find_most_similar_email(emails, "Alice ", ("2026-05-04", "sync"))
        self.assertEqual((score, match), (1.0, emails[2]))

    def test_no_email_for_person(self):
        self.assertEqual(find_most_similar_email([], "Alice", ("2026-05-04", "sync")), (0, None))


if __name__ == "__main__":
    unittest.main()
