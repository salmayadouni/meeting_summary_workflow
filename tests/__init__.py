"""
Offline test suite. Run with:  uv run python -m unittest discover -s tests -t .

A dummy API key is forced before any project module is imported, so a real key
from the shell or from .env can never be used by the tests.
"""

import os

os.environ["OPENAI_API_KEY"] = "sk-test-not-a-real-key"
