"""
Offline test suite. Run with:  uv run python -m unittest discover -s tests -t .

A dummy API key is forced before any project module is imported, so a real key
from the shell or from .env can never be used by the tests. As a safety net,
conversation files go to a throw-away directory for the whole test session
(OfflineTestCase also gives each test its own).
"""

import atexit
import os
import shutil
import tempfile

os.environ["OPENAI_API_KEY"] = "sk-test-not-a-real-key"

from src import config  # noqa: E402

_CONVERSATIONS_TMP = tempfile.mkdtemp(prefix="test-conversations-")
atexit.register(shutil.rmtree, _CONVERSATIONS_TMP, True)
config.CONVERSATIONS_DIR = _CONVERSATIONS_TMP
