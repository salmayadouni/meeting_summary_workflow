"""
Contact resolution: one shared, case- and whitespace-insensitive lookup used by the
agent, the fixed workflow, the Calendar MCP server and intent routing.

Fictional contacts only; the contacts file is a temporary copy (see OfflineTestCase).
"""

import asyncio
import json
import unittest

from mcp_servers.calendar_server import _resolve_emails
from src.services.contacts import AMBIGUOUS, FOUND, NOT_FOUND, load_contacts, normalise_name, resolve_contact
from src.session import UISession, sessions

from tests.helpers import OfflineTestCase
from tests.test_agent import EMAIL_ARGS, AgentTestCase, next_event, reply

CONTACTS = {
    "Casey Martin": "casey.martin@example.com",
    "Casey Lee": "casey.lee@example.com",
    "Robin": "robin@example.com",
    "Jordan Blake": "jordan@example.com",
}


class ResolveContactTests(unittest.TestCase):
    def test_case_and_whitespace_do_not_matter(self):
        for query in ("Robin", "robin", "ROBIN", "  robin ", "\trObIn\n"):
            with self.subTest(query=query):
                match = resolve_contact(query, CONTACTS)
                self.assertEqual((match.status, match.name, match.email), (FOUND, "Robin", "robin@example.com"))
        for query in ("jordan blake", "  JORDAN   Blake  "):
            with self.subTest(query=query):
                self.assertEqual(resolve_contact(query, CONTACTS).email, "jordan@example.com")

    def test_first_name_matches_a_single_full_name_and_the_reverse(self):
        self.assertEqual(resolve_contact("jordan", CONTACTS).name, "Jordan Blake")
        self.assertEqual(resolve_contact("Robin Silva", CONTACTS).name, "Robin")

    def test_several_matches_are_ambiguous_and_nothing_is_picked(self):
        match = resolve_contact("casey", CONTACTS)
        self.assertEqual(match.status, AMBIGUOUS)
        self.assertEqual(match.candidates, ["Casey Lee", "Casey Martin"])
        self.assertIsNone(match.email)
        self.assertIn("Ask the user", match.explanation())

    def test_full_name_beats_the_first_name_ambiguity(self):
        self.assertEqual(resolve_contact("casey MARTIN", CONTACTS).email, "casey.martin@example.com")

    def test_missing_or_empty_names_are_not_found_and_no_address_is_invented(self):
        for query in ("Taylor", "Jordan Smith", "", "   ", None, "casey.martin@example"):
            with self.subTest(query=query):
                match = resolve_contact(query, CONTACTS)
                self.assertEqual(match.status, NOT_FOUND)
                self.assertIsNone(match.email)

    def test_normalise_name(self):
        self.assertEqual(normalise_name("  Casey \t MARTIN "), "casey martin")
        self.assertEqual(normalise_name(None), "")


class LoadContactsTests(OfflineTestCase):
    def write(self, data) -> None:
        self.contacts_path.write_text(json.dumps(data), encoding="utf-8")

    def test_invalid_entries_are_ignored_and_values_trimmed(self):
        self.write({" Robin  Silva ": "  robin@example.com ", "NoAddress": "n/a", "Number": 3, "": "x@example.com"})
        self.assertEqual(load_contacts(), {"Robin Silva": "robin@example.com"})

    def test_a_file_that_is_not_an_object_loads_nothing(self):
        self.write(["robin@example.com"])
        self.assertEqual(load_contacts(), {})

    def test_missing_file_loads_nothing(self):
        self.contacts_path.unlink()
        self.assertEqual(load_contacts(), {})
        self.assertEqual(resolve_contact("Robin").status, NOT_FOUND)

    def test_edits_apply_to_the_next_lookup_no_cache(self):
        self.write({"Robin": "robin@example.com"})
        self.assertTrue(resolve_contact("robin").found)
        self.write({"Jordan": "jordan@example.com"})
        self.assertFalse(resolve_contact("robin").found)

    def test_calendar_server_uses_the_same_resolution(self):
        self.write(CONTACTS)
        attendees = _resolve_emails(["robin", " JORDAN blake ", "casey", "Taylor", "guest@example.com"], load_contacts())
        # "casey" is ambiguous and "Taylor" unknown: both left out, never guessed.
        self.assertEqual(attendees, [{"email": "robin@example.com"}, {"email": "jordan@example.com"},
                                     {"email": "guest@example.com"}])


class AgentContactTests(AgentTestCase):
    contacts = CONTACTS

    async def test_lowercase_name_from_the_notes_is_emailed_to_the_contact(self):
        task = asyncio.create_task(self.agent._execute(
            "send_email_with_confirmation", {**EMAIL_ARGS, "recipient_name": "jordan blake"}))
        await next_event(self.session, "confirm_email")
        await reply(self.session, "Y")
        result = await task
        self.assertEqual((result["status"], result["to"]), ("sent", "jordan@example.com"))
        self.assertEqual(self.mcp.await_args.args[2]["to_address"], "jordan@example.com")

    async def test_ambiguous_contact_fails_with_candidates_and_no_preview(self):
        result = await self.agent._execute("send_email_with_confirmation", {**EMAIL_ARGS, "recipient_name": "casey"})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["candidates"], ["Casey Lee", "Casey Martin"])
        self.assertTrue(self.session.sse_queue.empty())   # no preview shown
        self.mcp.assert_not_awaited()

    async def test_unknown_contact_fails_without_sending(self):
        result = await self.agent._execute("send_email_with_confirmation", {**EMAIL_ARGS, "recipient_name": "Taylor"})
        self.assertEqual(result, {"status": "failed", "reason": "Taylor not found in contacts"})
        self.mcp.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
