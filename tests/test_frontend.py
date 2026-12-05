"""
Frontend checks, run with the rest of the suite.

- The chat input logic (frontend/agent/chat.js) is unit-tested with Node's
  built-in test runner (tests/frontend/*.test.js, no npm dependency).
- The inline scripts of both pages must at least parse.
Skipped when Node.js is not installed.
"""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from src.config import AGENT_UI_DIR, PROJECT_ROOT, WORKFLOW_UI_DIR

NODE = shutil.which("node")


@unittest.skipUnless(NODE, "Node.js is not installed")
class FrontendTests(unittest.TestCase):
    def test_chat_logic_node_tests_pass(self):
        files = sorted(str(p) for p in (PROJECT_ROOT / "tests" / "frontend").glob("*.test.js"))
        self.assertTrue(files)
        result = subprocess.run([NODE, "--test", *files], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_inline_scripts_parse(self):
        for page in (AGENT_UI_DIR / "index.html", WORKFLOW_UI_DIR / "index.html"):
            html = page.read_text(encoding="utf-8")
            scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
            self.assertTrue(scripts, page)
            with self.subTest(page=page.parent.name), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "inline.js"
                path.write_text("\n".join(scripts), encoding="utf-8")
                result = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_agent_page_loads_the_chat_logic(self):
        html = (AGENT_UI_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('<script src="/static/chat.js"></script>', html)
        self.assertIn("new MeetingChat.Composer(notesEl)", html)


class StaticAssetTests(unittest.TestCase):
    def test_agent_server_serves_chat_logic(self):
        from fastapi.testclient import TestClient

        from src.api.app import app

        response = TestClient(app).get("/static/chat.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("class Composer", response.text)


if __name__ == "__main__":
    unittest.main()
