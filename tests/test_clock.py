"""
Runtime date context and the configured timezone (deterministic: the clock is frozen).

These tests check what the LLMs are *told* (reference dates, week boundaries,
timezone). How a real model then interprets "before the weekend" cannot be
tested offline.
"""

import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp_servers import calendar_server
from src import clock, config
from src.agent.meeting_agent import MeetingAgent
from src.agent.prompts import SYSTEM_PROMPT
from src.workflow.prompts import EXTRACTOR_PROMPT

from tests.helpers import OfflineTestCase, fake_completion, fake_openai_client

ZURICH = ZoneInfo("Europe/Zurich")


def frozen(*args) -> patch:
    return patch("src.clock.now", return_value=datetime(*args, tzinfo=ZURICH))


class DateContextTests(unittest.TestCase):
    def test_saturday(self):
        context = clock.date_context(datetime(2026, 12, 5, 15, 0, tzinfo=ZURICH))
        self.assertIn("today is Saturday 2026-12-05 (timezone Europe/Zurich)", context)
        self.assertIn("Monday 2026-11-30 to Sunday 2026-12-06", context)
        self.assertIn("its Friday is 2026-12-04", context)     # "before the weekend"
        self.assertIn("Next week starts on Monday 2026-12-07", context)

    def test_monday_and_sunday_belong_to_the_same_week(self):
        for day in (7, 13):   # Monday 7 and Sunday 13 December 2026
            with self.subTest(day=day):
                context = clock.date_context(datetime(2026, 12, day, 9, 0, tzinfo=ZURICH))
                self.assertIn("Monday 2026-12-07 to Sunday 2026-12-13", context)

    def test_new_year_is_decided_in_the_app_timezone_not_utc(self):
        """23:30 UTC on 31 December is already 1 January in Zurich."""
        utc_instant = datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc)
        with patch("src.clock.datetime") as fake_datetime:
            fake_datetime.now.side_effect = lambda tz: utc_instant.astimezone(tz)
            context = clock.date_context()
        self.assertIn("today is Friday 2027-01-01", context)
        self.assertIn("Monday 2026-12-28 to Sunday 2027-01-03", context)

    def test_timezone_is_configurable_and_validated(self):
        with patch.object(config, "APP_TIMEZONE", "America/New_York"):
            self.assertEqual(clock.now().tzinfo, ZoneInfo("America/New_York"))
            self.assertIn("timezone America/New_York", clock.date_context())
        with patch.object(config, "APP_TIMEZONE", "Mars/Olympus_Mons"), self.assertRaises(ZoneInfoNotFoundError):
            clock.app_timezone()

    def test_default_timezone_is_used_by_the_calendar_server(self):
        self.assertEqual(config.APP_TIMEZONE, "Europe/Zurich")
        self.assertEqual(calendar_server.TIMEZONE, config.APP_TIMEZONE)

    def test_regression_no_hard_coded_year_in_prompts(self):
        """Regression: the extractor was told "Current year: 2026", wrong from 1 January 2027."""
        self.assertNotIn("2026", EXTRACTOR_PROMPT)
        self.assertNotIn("Current year", EXTRACTOR_PROMPT)
        self.assertNotIn("2026", SYSTEM_PROMPT)


class AgentDateContextTests(OfflineTestCase):
    async def system_message(self) -> str:
        agent = MeetingAgent()
        agent.client = fake_openai_client(fake_completion("ok", finish_reason="stop"))
        await agent.run("Sync — notes without a year. Bob: report by Friday.")
        return agent.client.chat.completions.create.await_args.kwargs["messages"][0]["content"]

    async def test_agent_is_told_todays_date_at_run_time(self):
        with frozen(2026, 12, 5, 10, 0):
            first = await self.system_message()
        with frozen(2027, 3, 1, 10, 0):   # same process, later run: not frozen at import time
            later = await self.system_message()

        self.assertTrue(first.startswith(SYSTEM_PROMPT))
        self.assertIn("today is Saturday 2026-12-05", first)
        self.assertIn("today is Monday 2027-03-01", later)


if __name__ == "__main__":
    unittest.main()
