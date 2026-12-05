"""
Validation of LLM tool-call arguments (src/agent/tool_args.py) and its effect on the agent:
an invalid call is answered with an error and never reaches Gmail or Google Calendar.
"""

import json
import unittest
from types import SimpleNamespace

from src.agent.tool_args import TOOL_ARGS, InvalidToolCall, parse_arguments, validate_tool_args
from src.agent.tool_schemas import TOOLS

from tests.helpers import fake_completion, fake_openai_client
from tests.test_agent import EMAIL_ARGS, AgentTestCase

EVENT_ARGS = {"title": "Team Sync", "date": "2026-05-11", "time": "10:00", "location": "Zoom", "attendees": ["Alice"]}


def raw_tool_call(call_id: str, name: str, arguments: str):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=arguments))


class SchemaConsistencyTests(unittest.TestCase):
    def test_every_schema_has_a_model_with_the_same_fields(self):
        schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in TOOLS}
        self.assertEqual(set(schemas), set(TOOL_ARGS))
        for name, params in schemas.items():
            with self.subTest(name):
                model = TOOL_ARGS[name]
                self.assertEqual(set(params["properties"]), set(model.model_fields))
                required = {field for field, info in model.model_fields.items() if info.is_required()}
                # attendees is required in the schema but defaults to [] in the model (lenient on purpose)
                self.assertEqual(set(params["required"]) - {"attendees"}, required)


class ParseArgumentsTests(unittest.TestCase):
    def test_valid_object(self):
        self.assertEqual(parse_arguments('{"title": "x"}'), {"title": "x"})

    def test_malformed_json_empty_and_non_objects_are_rejected(self):
        for raw in ['{"title": "x"', "", None, "[1, 2]", '"text"', "null"]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_arguments(raw)


class ValidateToolArgsTests(unittest.TestCase):
    def errors(self, tool: str, args: dict) -> list[str]:
        with self.assertRaises(InvalidToolCall) as ctx:
            validate_tool_args(tool, args)
        self.assertEqual(ctx.exception.result["status"], "invalid_arguments")
        return ctx.exception.result["errors"]

    def test_valid_email_args_are_normalised(self):
        args = validate_tool_args("send_email_with_confirmation", dict(EMAIL_ARGS, recipient_name="  Alice ", extra="x"))
        self.assertEqual(args["recipient_name"], "Alice")
        self.assertNotIn("extra", args)

    def test_optional_next_meeting_fields_may_be_missing_or_null(self):
        args = {k: v for k, v in EMAIL_ARGS.items() if not k.startswith("next_meeting")}
        self.assertIsNone(validate_tool_args("send_email_with_confirmation", args)["next_meeting_date"])
        validate_tool_args("send_email_with_confirmation", dict(args, next_meeting_location=None))
        # written dates are accepted for the invite (the .ics builder understands them)
        validate_tool_args("send_email_with_confirmation", dict(EMAIL_ARGS, next_meeting_date="May 11, 2026"))

    def test_missing_required_fields(self):
        errors = self.errors("send_email_with_confirmation", {"recipient_name": "Alice"})
        self.assertTrue(any(e.startswith("recipient_type:") for e in errors))
        self.assertTrue(any(e.startswith("body:") for e in errors))

    def test_invalid_values(self):
        cases = [
            ("send_email_with_confirmation", dict(EMAIL_ARGS, recipient_type="boss"), "recipient_type"),
            ("send_email_with_confirmation", dict(EMAIL_ARGS, recipient_name="   "), "recipient_name"),
            ("send_email_with_confirmation", dict(EMAIL_ARGS, body=42), "body"),
            ("send_email_with_confirmation", dict(EMAIL_ARGS, next_meeting_time="10am"), "next_meeting_time"),
            ("send_email_with_confirmation", dict(EMAIL_ARGS, next_meeting_date="soon"), "next_meeting_date"),
            ("create_calendar_event", dict(EVENT_ARGS, date="11/05/2026"), "date"),
            ("create_calendar_event", dict(EVENT_ARGS, date="2026-02-30"), "date"),
            ("create_calendar_event", dict(EVENT_ARGS, time="25:00"), "time"),
            ("create_calendar_event", dict(EVENT_ARGS, attendees="Alice"), "attendees"),
            ("delete_calendar_event", {"title": ""}, "title"),
            ("format_summary", {"summary": None}, "summary"),
        ]
        for tool, args, field in cases:
            with self.subTest(tool=tool, field=field):
                self.assertTrue(any(e.startswith(field) for e in self.errors(tool, args)))

    def test_unknown_tool(self):
        with self.assertRaises(InvalidToolCall) as ctx:
            validate_tool_args("launch_rocket", {})
        self.assertEqual(ctx.exception.result["status"], "unknown_tool")
        self.assertIn("No action was taken", ctx.exception.result["detail"])


class AgentRejectsInvalidCallsTests(AgentTestCase):
    """Invalid calls are answered with an error and have no side effect."""

    async def test_invalid_calls_trigger_no_external_action(self):
        cases = [
            ("send_email_with_confirmation", dict(EMAIL_ARGS, recipient_type="boss")),
            ("send_email_with_confirmation", {k: v for k, v in EMAIL_ARGS.items() if k != "meeting_date"}),
            ("create_calendar_event", dict(EVENT_ARGS, date="next Tuesday")),
            ("delete_calendar_event", {}),
            ("launch_rocket", {"target": "moon"}),
        ]
        for tool, args in cases:
            with self.subTest(tool=tool):
                result = await self.agent._execute(tool, args)
                self.assertIn(result["status"], ("invalid_arguments", "unknown_tool"))
        self.mcp.assert_not_awaited()
        self.assertTrue(self.session.sse_queue.empty())   # no email preview was shown
        self.assertFalse(self.memory_path.exists())        # nothing recorded

    async def test_regression_malformed_json_is_reported_to_the_model_and_the_run_continues(self):
        """Regression: json.loads raised inside the loop, aborting the whole run with a raw JSONDecodeError."""
        self.agent.client = fake_openai_client(
            fake_completion(None, [raw_tool_call("c1", "delete_calendar_event", '{"title": "Weekly"')],
                            finish_reason="tool_calls"),
            fake_completion(None, [raw_tool_call("c2", "delete_calendar_event", '{"title": "Weekly"}')],
                            finish_reason="tool_calls"),
            fake_completion("Done.", finish_reason="stop"),
        )
        self.mcp.return_value = [{"title": "Weekly", "status": "deleted"}]

        await self.agent.run("notes")

        events = []
        while not self.session.sse_queue.empty():
            events.append(self.session.sse_queue.get_nowait())
        self.assertNotIn("error", [e["type"] for e in events])
        self.assertEqual(events[0], {"type": "tool_call", "call_id": "c1", "tool": "delete_calendar_event",
                                     "args": {"_raw": '{"title": "Weekly"'}})
        self.assertEqual(events[1]["result"]["status"], "invalid_arguments")

        # The model saw the error, then corrected itself: exactly one real deletion.
        second_request = self.agent.client.chat.completions.create.await_args_list[1].kwargs["messages"]
        self.assertIn("not valid JSON", json.loads(second_request[3]["content"])["errors"][0])
        self.mcp.assert_awaited_once()

    async def test_invalid_format_summary_does_not_emit_a_result(self):
        await self.agent._run_tool_call(raw_tool_call("c1", "format_summary", '{"summary": ""}'))
        types = [self.session.sse_queue.get_nowait()["type"] for _ in range(self.session.sse_queue.qsize())]
        self.assertEqual(types, ["tool_call", "tool_result"])

    async def test_valid_call_still_works(self):
        self.mcp.return_value = {"status": "created"}
        result = await self.agent._execute("create_calendar_event", dict(EVENT_ARGS, title="  Team Sync "))
        self.assertEqual(result, {"status": "created"})
        self.assertEqual(self.mcp.await_args.args[2]["title"], "Team Sync")


if __name__ == "__main__":
    unittest.main()
