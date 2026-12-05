"""
Keep secrets and oversized values out of stored records and the LLM context.

Credentials never enter the agent's data in the first place (OAuth tokens stay
in the MCP servers, the OpenAI key in the client); this is the second line of
defence for anything the model or a service might echo back.
"""

import re
from typing import Any

from src import config

REDACTED = "[redacted]"
MAX_STRING = 2000
MAX_ITEMS = 50

_SECRET_KEY = re.compile(r"token|secret|passw|api[_-]?key|authori[sz]ation|credential|cookie", re.I)
_SECRET_VALUE = re.compile(
    r"sk-[A-Za-z0-9_\-]{8,}"            # OpenAI keys
    r"|ya29\.[A-Za-z0-9_\-.]+"          # Google access tokens
    r"|1//[A-Za-z0-9_\-]{10,}"          # Google refresh tokens
    r"|GOCSPX-[A-Za-z0-9_\-]+"          # Google OAuth client secrets
    r"|AIza[0-9A-Za-z_\-]{20,}"         # Google API keys
    r"|Bearer\s+[A-Za-z0-9_\-.=]+",
)


def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}… [{len(text) - limit} more characters omitted]"


def sanitize(value: Any, max_string: int = MAX_STRING) -> Any:
    """Copy of `value` with secret-looking keys/values redacted and long strings/lists cut."""
    if isinstance(value, dict):
        return {
            key: REDACTED if _SECRET_KEY.search(str(key)) else sanitize(item, max_string)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize(item, max_string) for item in list(value)[:MAX_ITEMS]]
    if isinstance(value, str):
        text = _SECRET_VALUE.sub(REDACTED, value)
        if config.OPENAI_API_KEY and len(config.OPENAI_API_KEY) >= 8:
            text = text.replace(config.OPENAI_API_KEY, REDACTED)
        return truncate(text, max_string)
    return value
